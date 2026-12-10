#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.11"
# dependencies = []
# ///
"""Inspect and manage macOS settings tracked by systools."""

import argparse
import fcntl
import json
import os
import plistlib
import re
import subprocess
import sys
import tempfile
from collections.abc import Callable
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from pathlib import Path


STATE_DIR = Path.home() / '.local/state/systools'
PLIST_DIR = Path('/System/Library/LaunchAgents')
OVERRIDE = re.compile(r'"([^"\n]+)"\s*=>\s*(enabled|disabled|true|false)')


@dataclass(frozen=True)
class Observation:
    actual: str
    components: dict[str, str]


@dataclass(frozen=True)
class Tweak:
    description: str
    values: tuple[str, ...]
    read: Callable[[], Observation]
    apply: Callable[[str, Observation], None]


@dataclass(frozen=True)
class Change:
    desired: str
    requested_at: str
    verified_at: str | None = None


def launchctl(action: str, target: str) -> str:
    result = subprocess.run(['/bin/launchctl', action, target], capture_output=True, text=True, timeout=10)
    if result.returncode:
        detail = result.stderr.strip() or result.stdout.strip() or f'exit {result.returncode}'
        raise RuntimeError(f'launchctl {action} {target}: {detail}')
    return result.stdout


def gui_domain() -> str:
    uid = os.getuid()
    if uid == 0:
        raise RuntimeError('Run as the logged-in macOS user without sudo.')
    return f'gui/{uid}'


def read_overrides(domain: str) -> dict[str, bool]:
    lines = launchctl('print-disabled', domain).strip().splitlines()
    if len(lines) < 2 or lines[0].strip() != 'disabled services = {' or lines[-1].strip() != '}':
        raise RuntimeError(f'Unrecognized launchctl print-disabled output for {domain}.')

    overrides = {}
    for line in lines[1:-1]:
        if not line.strip():
            continue
        match = OVERRIDE.fullmatch(line.strip())
        if not match:
            raise RuntimeError(f'Unrecognized entry in launchctl print-disabled {domain}: {line.strip()}')
        label, value = match.groups()
        overrides[label] = value in {'disabled', 'true'}
    return overrides


@dataclass(frozen=True)
class LaunchAgents:
    labels: tuple[str, ...]

    def read(self) -> Observation:
        overrides = read_overrides(gui_domain())
        components = {}
        for label in self.labels:
            path = PLIST_DIR / f'{label}.plist'
            with path.open('rb') as file:
                plist = plistlib.load(file)
            if plist.get('Label') != label:
                raise RuntimeError(f'Unexpected LaunchAgent label in {path}.')
            disabled = overrides.get(label, plist.get('Disabled', False))
            components[label] = 'off' if disabled else 'on'

        values = set(components.values())
        actual = values.pop() if len(values) == 1 else 'mixed'
        return Observation(actual, components)

    def apply(self, value: str, before: Observation) -> None:
        action = 'enable' if value == 'on' else 'disable'
        domain = gui_domain()
        for label in self.labels:
            if before.components[label] != value:
                launchctl(action, f'{domain}/{label}')


SCHEDULE_EVENT = re.compile(
    r'^\s*(wakepoweron|wake|poweron|sleep|shutdown|restart)\s+at\s+(\d{1,2}):(\d{2})([AP]M)\s+(.+?)\s*$'
)
SCHEDULE_PRESETS = {
    'sleep-0130-wake-0530': ('01:30', '05:30'),
    'sleep-0500-wake-0600': ('05:00', '06:00'),
}


def to_24h(hour: str, minute: str, meridiem: str) -> str:
    h = int(hour) % 12 + (12 if meridiem == 'PM' else 0)
    return f'{h:02d}:{minute}'


def read_sleep_schedule() -> Observation:
    result = subprocess.run(['/usr/bin/pmset', '-g', 'sched'], capture_output=True, text=True, timeout=10)
    if result.returncode:
        raise RuntimeError(f'pmset -g sched: {result.stderr.strip() or result.returncode}')
    events = {}
    in_repeating = False
    for line in result.stdout.splitlines():
        if line.startswith('Repeating power events'):
            in_repeating = True
        elif not line.startswith(' '):
            in_repeating = False
        elif in_repeating and (match := SCHEDULE_EVENT.match(line)):
            kind, hour, minute, meridiem, days = match.groups()
            events['sleep' if kind in ('sleep', 'shutdown', 'restart') else 'wake'] = (
                f'{to_24h(hour, minute, meridiem)} ({days})'
            )
    sleep, wake = events.get('sleep', 'none'), events.get('wake', 'none')
    actual = 'off' if not events else 'custom'
    for name, (preset_sleep, preset_wake) in SCHEDULE_PRESETS.items():
        if sleep == f'{preset_sleep} (every day)' and wake == f'{preset_wake} (every day)':
            actual = name
    return Observation(actual, {'sleep': sleep, 'wake': wake})


def apply_sleep_schedule(value: str, before: Observation) -> None:
    """pmset repeat needs root: try passwordless sudo, otherwise tell the user the exact command."""
    if value == 'off':
        command = ['pmset', 'repeat', 'cancel']
    else:
        sleep, wake = SCHEDULE_PRESETS[value]
        command = ['pmset', 'repeat', 'wakeorpoweron', 'MTWRFSU', f'{wake}:00', 'sleep', 'MTWRFSU', f'{sleep}:00']
    result = subprocess.run(['/usr/bin/sudo', '-n', *command], capture_output=True, text=True, timeout=10)
    if result.returncode:
        raise RuntimeError(f'needs root. Run it yourself, then repeat this `set` to verify: sudo {" ".join(command)}')


PHOTOS_AGENTS = LaunchAgents(('com.apple.mediaanalysisd', 'com.apple.photoanalysisd'))
TWEAKS = {
    'sleep-schedule': Tweak(
        'Daily scheduled sleep and wake (pmset repeat, every day); off cancels both. '
        'Only these two events; other power settings untouched.',
        (*SCHEDULE_PRESETS, 'off'),
        read_sleep_schedule,
        apply_sleep_schedule,
    ),
    'photos-analysis': Tweak(
        'Allow background Photos library analysis for the current macOS user.',
        ('on', 'off'),
        PHOTOS_AGENTS.read,
        PHOTOS_AGENTS.apply,
    ),
}


def read_changes() -> dict[str, Change]:
    path = STATE_DIR / 'tweaks.json'
    if not path.exists():
        return {}
    data = json.loads(path.read_text())
    if not isinstance(data, dict):
        raise ValueError(f'Expected a JSON object in {path}.')
    changes = {}
    for name, record in data.items():
        if (
            not isinstance(record, dict)
            or not isinstance(record.get('desired'), str)
            or not isinstance(record.get('requested_at'), str)
            or (record.get('verified_at') is not None and not isinstance(record['verified_at'], str))
        ):
            raise ValueError(f'Invalid record for {name} in {path}.')
        changes[name] = Change(record['desired'], record['requested_at'], record.get('verified_at'))
    return changes


def write_changes(changes: dict[str, Change]) -> None:
    with tempfile.TemporaryDirectory(dir=STATE_DIR) as directory:
        path = Path(directory) / 'tweaks.json'
        data = {name: asdict(change) for name, change in changes.items()}
        with path.open('w', encoding='utf-8') as file:
            json.dump(data, file, indent=2, sort_keys=True)
            file.write('\n')
        path.chmod(0o600)
        path.replace(STATE_DIR / path.name)


def timestamp() -> str:
    return datetime.now(UTC).isoformat(timespec='seconds')


def set_tweak(name: str, value: str) -> tuple[Observation, Change]:
    tweak = TWEAKS[name]
    STATE_DIR.mkdir(parents=True, exist_ok=True, mode=0o700)
    with (STATE_DIR / 'tweaks.lock').open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        changes = read_changes()
        before = tweak.read()
        previous = changes.get(name)
        if before.actual == value and previous and previous.desired == value and previous.verified_at:
            return before, previous

        retrying = previous and previous.desired == value and not previous.verified_at
        requested_at = previous.requested_at if retrying else timestamp()
        changes[name] = Change(value, requested_at)
        write_changes(changes)
        if before.actual != value:
            tweak.apply(value, before)
        after = tweak.read()
        if after.actual != value:
            raise RuntimeError(f'{name} is {after.actual}, expected {value}. Run `mac-tweaks.py status {name}`.')

        change = Change(value, requested_at, timestamp())
        changes[name] = change
        write_changes(changes)
        return after, change


def status_row(observation: Observation, change: Change | None) -> dict:
    row = asdict(observation)
    if change is None:
        return {**row, 'desired': None, 'requested_at': None, 'verified_at': None, 'state': 'unmanaged'}

    state = 'pending'
    if change.verified_at:
        state = 'in-sync' if observation.actual == change.desired else 'drift'
    return {**row, **asdict(change), 'state': state}


def print_status(rows: dict[str, dict], *, json_output: bool = False) -> None:
    if json_output:
        print(json.dumps(rows, indent=2))
        return
    for name, row in rows.items():
        print(f'{name}: {row["actual"]}  (requested: {row["desired"] or "—"}, {row["state"]})')
        for component, value in row['components'].items():
            print(f'  {component}: {value}')
        if row['requested_at']:
            print(f'  Requested at {row["requested_at"]}')
        if row['verified_at']:
            print(f'  Verified at {row["verified_at"]}')


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest='command')
    commands.add_parser('list', help='list supported tweaks and their values')
    status = commands.add_parser('status', help='read launchd and compare with saved intent (default)')
    status.add_argument('name', nargs='?', choices=TWEAKS)
    status.add_argument('--json', action='store_true', help='print structured status')
    setting = commands.add_parser('set', help='set a tweak for the current user and verify the result')
    setting.add_argument('name', choices=TWEAKS)
    setting.add_argument('value', help='one of the values shown by list')
    args = parser.parse_args(argv)

    try:
        if args.command == 'list':
            for name, tweak in TWEAKS.items():
                print(f'{name} ({", ".join(tweak.values)}): {tweak.description}')
        elif args.command == 'set':
            values = TWEAKS[args.name].values
            if args.value not in values:
                setting.error(f'{args.name} accepts: {", ".join(values)}')
            observation, change = set_tweak(args.name, args.value)
            print_status({args.name: status_row(observation, change)})
        else:
            changes = read_changes()
            name = getattr(args, 'name', None)
            names = (name,) if name else TWEAKS
            rows = {name: status_row(TWEAKS[name].read(), changes.get(name)) for name in names}
            print_status(rows, json_output=getattr(args, 'json', False))
    except (OSError, RuntimeError, ValueError, plistlib.InvalidFileException, subprocess.TimeoutExpired) as error:
        print(f'mac-tweaks.py: {error}', file=sys.stderr)
        return 1
    return 0


if __name__ == '__main__':
    sys.exit(main())
